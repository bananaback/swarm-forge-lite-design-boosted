#!/usr/bin/env python3
"""Install this pack for one project: inspect, ask, apply (with optional scaffold).

    python3 tools/install.py inspect --root ../myproj [--sidecar [PATH]]
    python3 tools/install.py apply --answers tmp/install-answers.json [--scaffold] [--dry-run] [--sidecar [PATH]]
    python3 tools/install.py apply --root ../myproj --name myproj [--sidecar [PATH]]

`inspect` writes a brief: workspace mode (`existing`, `multi_project`, or
`greenfield`), layout facts, guesses, missing answers, and detected Python /
native tooling while skipping the pack checkout itself. `apply` turns an answers
file into `config/pack.local.json`, a `design/` folder, an untracked
`PROJECT.md`, and (when `--scaffold` or `"scaffold": true` is passed for a new
project) a clean starter layout that validates immediately.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]

SOURCE_CANDIDATES = ("app", "src")
DESIGN_FILES = ("runtime.json", "overlay.json", "policy.json")
CORE_PYTHON_TOOLS = ("pytest", "coverage", "ruff", "hypothesis")
NATIVE_EXTENSIONS = (".c", ".cc", ".cpp", ".cxx", ".cu", ".cuh")
NATIVE_FILENAMES = ("CMakeLists.txt",)
_PROJECT_MANIFESTS = (
    "pyproject.toml",
    "setup.py",
    "Cargo.toml",
    "package.json",
    "CMakeLists.txt",
)
_NON_SOURCE_DIRS = frozenset(
    {
        "tests",
        "test",
        "docs",
        "doc",
        "scripts",
        "design",
        "tmp",
        "local",
        "build",
        "dist",
    }
)
LOCAL_NATIVE_TOOLS = (
    "gcc",
    "g++",
    "clang++",
    "clang-tidy",
    "clang-format",
    "cppcheck",
    "cmake",
    "ninja",
    "gdb",
    "valgrind",
    "bear",
    "nm",
    "ldd",
)
_SKIP_SCAN_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        ".venvs",
        "node_modules",
        "__pycache__",
        "build",
        "target",
        ".pytest_cache",
        ".ruff_cache",
    }
)
_GITIGNORE_DEFAULTS = (
    "tmp/",
    "local/",
    "config/pack.local.json",
    "PROJECT.md",
)


def _is_pack_path(path: Path) -> bool:
    """True when `path` is the pack checkout or sits inside it."""
    try:
        resolved = path.resolve()
        pack_resolved = PACK.resolve()
    except OSError:
        return False
    return resolved == pack_resolved or pack_resolved in resolved.parents


def _git_root(path: Path) -> Path:
    if not path.exists():
        return path
    result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        top = Path(result.stdout.strip()).resolve()
        if not _is_pack_path(top):
            return top
    return path


def _detect_source_root(top: Path) -> str:
    found = _first_dir(top, SOURCE_CANDIDATES)
    if found:
        return found
    if not top.is_dir():
        return ""
    pkg_dirs = [
        entry.name
        for entry in sorted(top.iterdir())
        if entry.is_dir()
        and not _is_pack_path(entry)
        and not entry.name.startswith(".")
        and entry.name not in _SKIP_SCAN_DIRS
        and entry.name not in _NON_SOURCE_DIRS
        and (entry / "__init__.py").is_file()
    ]
    return "." if pkg_dirs else ""


def _discover_siblings(top: Path) -> list[str]:
    """List direct child directories under `top` that look like standalone projects."""
    if not top.is_dir():
        return []
    siblings: list[str] = []
    for entry in sorted(top.iterdir()):
        if not entry.is_dir():
            continue
        if (
            entry.name.startswith(".")
            or entry.name in _SKIP_SCAN_DIRS
            or _is_pack_path(entry)
        ):
            continue
        looks_like_project = (
            (entry / ".git").exists()
            or any((entry / manifest).is_file() for manifest in _PROJECT_MANIFESTS)
            or any((entry / candidate).is_dir() for candidate in SOURCE_CANDIDATES)
        )
        if looks_like_project:
            siblings.append(entry.name)
    return siblings


def _has_project_manifest(top: Path) -> bool:
    return top.is_dir() and any(
        (top / manifest).is_file() for manifest in _PROJECT_MANIFESTS
    )


def _first_dir(root: Path, names: tuple[str, ...]) -> str:
    for name in names:
        if (root / name).is_dir():
            return name
    return ""


def _specs(docs: Path) -> dict[str, str]:
    folder = docs / "specs"
    if not folder.is_dir():
        return {}
    return {
        path.name: path.stem.split("-", 1)[-1].replace("-", "_")
        for path in sorted(folder.glob("*.md"))
    }


def _venv_python(venv_dir: Path) -> str | None:
    for rel in ("bin/python3", "bin/python", "Scripts/python.exe"):
        cand = venv_dir / rel
        if cand.is_file():
            return str(cand)
    return None


def _candidate_venvs(root: Path) -> list[str]:
    candidates: list[Path] = [
        root / ".venv",
        root / "venv",
        root.parent / ".venvs" / root.name,
        root.parent / ".venv",
        root.parent / "venv",
    ]
    venvs_root = root.parent / ".venvs"
    if venvs_root.is_dir():
        for entry in sorted(venvs_root.iterdir()):
            if entry.is_dir() and entry not in candidates:
                candidates.append(entry)
    found: list[str] = []
    seen: set[str] = set()
    for venv_dir in candidates:
        py = _venv_python(venv_dir)
        if py and py not in seen:
            seen.add(py)
            found.append(py)
    return found


def _probe_python_modules(python_exe: str, modules: tuple[str, ...]) -> dict[str, bool]:
    try:
        same_exe = Path(python_exe).resolve() == Path(sys.executable).resolve()
    except OSError:
        same_exe = False
    if same_exe:
        return {mod: importlib.util.find_spec(mod) is not None for mod in modules}
    script = (
        "import importlib.util, json; "
        f"mods = {list(modules)!r}; "
        "print(json.dumps({m: (importlib.util.find_spec(m) is not None) for m in mods}))"
    )
    proc = subprocess.run(
        [python_exe, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        try:
            parsed = json.loads(proc.stdout.strip())
            if isinstance(parsed, dict):
                return {mod: bool(parsed.get(mod, False)) for mod in modules}
        except ValueError:
            pass
    return {mod: False for mod in modules}


def _has_native_sources(root: Path) -> bool:
    if not root.is_dir():
        return False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d
            for d in sorted(dirnames)
            if d not in _SKIP_SCAN_DIRS
            and not d.startswith(".")
            and not _is_pack_path(Path(dirpath) / d)
        ]
        for fname in filenames:
            if (
                fname in NATIVE_FILENAMES
                or Path(fname).suffix.lower() in NATIVE_EXTENSIONS
            ):
                return True
    return False


def detect_tooling(root: Path) -> dict:
    """Probe local Python version, virtualenvs, dev packages, git, and native tools."""
    resolved = root.resolve()
    venvs = _candidate_venvs(resolved)
    active_python = venvs[0] if venvs else sys.executable
    py_modules = _probe_python_modules(active_python, CORE_PYTHON_TOOLS)
    missing_python = [mod for mod, ok in py_modules.items() if not ok]

    has_native = _has_native_sources(resolved)
    native_tools: dict[str, str | None] = {}
    missing_native: list[str] = []
    if has_native:
        native_tools = {name: shutil.which(name) for name in LOCAL_NATIVE_TOOLS}
        missing_native = [name for name, path in native_tools.items() if not path]

    return {
        "os": f"{platform.system()} {platform.machine()}".strip(),
        "python_version": platform.python_version(),
        "python_ok": sys.version_info >= (3, 11),
        "git": shutil.which("git"),
        "venvs": venvs,
        "selected_python": active_python,
        "python_tools": py_modules,
        "missing_python_tools": missing_python,
        "has_native": has_native,
        "native_tools": native_tools,
        "missing_native_tools": missing_native,
    }


def _recommended_scaffold(name: str, top: Path) -> dict:
    return {
        "name": name,
        "root": str(top),
        "source_roots": ["src"],
        "class_root": "src",
        "test_paths": ["tests"],
        "unit_paths": "tests/unit",
        "features": "tests/features",
        "docs_root": "docs",
        "design_root": "design",
        "specs": {"01-core.md": "core"},
        "subsystems": [{"number": "01", "label": "core", "packages": ["core"]}],
        "acceptance_command": "",
        "artifacts_root": f"<PACK>/tmp/{name}",
        "policy_file": "design/policy.json",
        "scaffold": True,
    }


def _has_dir_with_suffix(directory: Path, suffix: str) -> bool:
    """Return True if ``directory`` directly contains at least one file with ``suffix``."""
    if not directory.is_dir():
        return False
    try:
        return any(
            entry.is_file() and entry.name.endswith(suffix)
            for entry in directory.iterdir()
        )
    except OSError:
        return False


def _probe_artifact_paths(root: Path, prefix: str = "") -> list[str]:
    """Probe known SwarmForge paths directly under *root* (no recursion)."""
    found: list[str] = []
    for rel in (
        "design/policy.json",
        "design/overlay.json",
        "design/runtime.json",
        ".swarmforge.json",
    ):
        if (root / rel).is_file():
            found.append(f"{prefix}{rel}")
    if _has_dir_with_suffix(root / "docs" / "specs", ".md"):
        found.append(f"{prefix}docs/specs/*.md")
    if _has_dir_with_suffix(root / "tests" / "features", ".feature"):
        found.append(f"{prefix}tests/features/*.feature")
    return found


def detect_artifact_mode(top: Path, pack: Path, name: str) -> dict:
    """Shallow O(1) mode classifier (in-repo / hybrid / sidecar).

    Probes known top-level SwarmForge paths and the same paths one level down
    in immediate non-skipped child directories (one service per child); never
    walks deep subtrees like ``node_modules`` or ``.venv``.
    """
    detected: list[str] = []
    if top.is_dir():
        detected.extend(_probe_artifact_paths(top))
        for child in sorted(top.iterdir()):
            if not child.is_dir():
                continue
            if (
                child.name.startswith(".")
                or child.name in _SKIP_SCAN_DIRS
                or _is_pack_path(child)
            ):
                continue
            detected.extend(
                _probe_artifact_paths(child, prefix=f"{child.name}/")
            )

    vault = (Path(pack) / "local" / "vault" / name) if name else None
    sidecar_exists = bool(
        vault is not None
        and vault.is_dir()
        and any(
            (vault / rel).exists()
            for rel in ("design", "docs/specs", "features", "sync.json")
        )
    )

    if detected and sidecar_exists:
        recommended_mode = "hybrid"
        mode_reason = (
            "repo carries SwarmForge artifacts and a sidecar vault exists; "
            "maintain both intentionally without drift"
        )
    elif detected:
        recommended_mode = "in-repo"
        mode_reason = (
            "repo already carries SwarmForge artifacts and no sidecar vault exists; "
            "maintain in-repo"
        )
    else:
        recommended_mode = "sidecar"
        mode_reason = (
            "SwarmForge artifacts are absent from repo; keep design/specs/features "
            "stealth in the sidecar vault under local/vault/<project>"
        )

    return {
        "detected_in_repo_artifacts": detected,
        "sidecar_vault_exists": sidecar_exists,
        "recommended_mode": recommended_mode,
        "mode_reason": mode_reason,
    }


def detect(root: Path) -> dict:
    """Facts, guesses, tooling, workspace mode, and gaps for one path; never writes."""
    root = root.resolve()
    top = _git_root(root)
    exists = top.is_dir()
    source = _detect_source_root(top)
    docs = top / "docs"
    tests = top / "tests"
    acceptance = tests / "acceptance" / "run_acceptance.py"
    subsystems = []
    if source and (top / source).is_dir():
        scan_root = top if source == "." else (top / source)
        for package in sorted(p for p in scan_root.iterdir() if p.is_dir()):
            if (
                package.name.startswith(("__", "."))
                or package.name in _SKIP_SCAN_DIRS
                or _is_pack_path(package)
                or (source == "." and package.name in _NON_SOURCE_DIRS)
            ):
                continue
            if source == "." and not (package / "__init__.py").is_file():
                continue
            subsystems.append(
                {"number": "", "label": package.name, "packages": [package.name]}
            )
    entry = {
        "project_root": os.path.relpath(top, PACK),
        "source_roots": [source] if source else [],
        "class_root": source,
        "test_paths": ["tests"] if tests.is_dir() else [],
        "unit_paths": "tests/unit" if (tests / "unit").is_dir() else "",
        "features": "tests/features" if (tests / "features").is_dir() else "",
        "docs_root": "docs" if docs.is_dir() else "",
        "design_root": "design",
        "specs": _specs(docs),
        "subsystems": subsystems,
        "acceptance_command": (
            "python3 tests/acceptance/run_acceptance.py" if acceptance.is_file() else ""
        ),
        "artifacts_root": f"<PACK>/tmp/{top.name}",
        "policy_file": "design/policy.json",
    }
    certainties = {
        key: ("fact" if value else "missing") for key, value in entry.items()
    }
    for key in ("design_root", "artifacts_root", "policy_file"):
        certainties[key] = "guess"
    questions = [key for key, value in certainties.items() if value == "missing"]
    siblings = _discover_siblings(top)
    if (
        entry["source_roots"]
        or entry["test_paths"]
        or entry["docs_root"]
        or _has_project_manifest(top)
    ):
        workspace_mode = "existing"
    elif siblings:
        workspace_mode = "multi_project"
    else:
        workspace_mode = "greenfield"

    name = top.name.lower()
    tooling = detect_tooling(top)
    artifact_mode = detect_artifact_mode(top, PACK, name)
    report = {
        "name": name,
        "root": str(top),
        "exists": exists,
        "workspace_mode": workspace_mode,
        "sibling_projects": siblings,
        "entry": entry,
        "certainties": certainties,
        "questions": questions,
        "tooling": tooling,
        "recommended_sidecar": f"<PACK>/local/vault/{name}",
        **artifact_mode,
    }
    if workspace_mode == "greenfield":
        report["recommended_scaffold"] = _recommended_scaffold(name, top)
    return report


def brief(report: dict) -> str:
    tooling = report.get("tooling") or {}
    mode = report.get("workspace_mode", "existing")
    siblings = report.get("sibling_projects") or []
    lines = [
        f"# Install brief — {report['name']}",
        "",
        f"Detected root: `{report['root']}` (mode: `{mode}`, exists: `{'yes' if report.get('exists', True) else 'no'}`)",
        "",
    ]
    if siblings:
        lines += [
            "## Sibling projects",
            "",
            *[f"- `{sub}` (`{(Path(report['root']) / sub).resolve()}`)" for sub in siblings],
            "",
        ]
    lines += [
        "| key | value | certainty |",
        "|---|---|---|",
    ]
    for key, value in report["entry"].items():
        shown = json.dumps(value) if not isinstance(value, str) else value
        lines.append(f"| `{key}` | `{shown}` | {report['certainties'][key]} |")

    if tooling:
        missing_py = tooling.get("missing_python_tools") or []
        py_status = (
            "all present" if not missing_py else f"missing: {', '.join(missing_py)}"
        )
        lines += [
            "",
            "## Tooling & Environment",
            "",
            "| check | status |",
            "|---|---|",
            f"| os / python | `{tooling.get('os', '-')}` / `{tooling.get('python_version', '-')}` |",
            f"| git | `{tooling.get('git') or 'missing'}` |",
            f"| selected_python | `{tooling.get('selected_python', '-')}` |",
            f"| dev_packages | {py_status} |",
            f"| native_sources | `{'yes' if tooling.get('has_native') else 'no'}` |",
        ]
        if tooling.get("has_native"):
            missing_nat = tooling.get("missing_native_tools") or []
            nat_status = (
                "all present"
                if not missing_nat
                else f"missing: {', '.join(missing_nat)}"
            )
            lines.append(f"| native_tools | {nat_status} |")

    lines += [
        "",
        "## Mode recommendation",
        "",
        f"- recommended_mode: `{report.get('recommended_mode', 'sidecar')}` "
        f"({report.get('mode_reason', '-')})",
        f"- sidecar_vault_exists: `{'yes' if report.get('sidecar_vault_exists') else 'no'}`",
        f"- detected_in_repo_artifacts: `{', '.join(report.get('detected_in_repo_artifacts') or []) or 'none'}`",
        "",
        "## Questions",
        "",
    ]
    lines += [f"- {question}" for question in report["questions"]] or ["- none"]
    skeleton = report.get("recommended_scaffold") or {
        "name": report["name"],
        "root": report["root"],
        **report["entry"],
    }
    heading = (
        "## Recommended greenfield scaffold answers"
        if "recommended_scaffold" in report
        else "## Answers skeleton"
    )
    lines += [
        "",
        heading,
        "",
        "```json",
        json.dumps(skeleton, indent=2),
        "```",
    ]
    return "\n".join(lines) + "\n"


def _render_project_md(template: str, *, name: str, entry: dict, root: Path) -> str:
    source_roots = ", ".join(entry.get("source_roots") or []) or "-"
    replacements = {
        "<name>": name,
        "<project_root>": str(entry.get("project_root") or root),
        "<source root>": source_roots,
        "<source_roots>": source_roots,
        "<docs root>": str(entry.get("docs_root") or "-"),
        "<docs_root>": str(entry.get("docs_root") or "-"),
        "<design_root>": str(entry.get("design_root") or "-"),
        "<artifacts_root>": str(entry.get("artifacts_root") or f"<PACK>/tmp/{name}"),
    }
    rendered = template
    for old, new in replacements.items():
        rendered = rendered.replace(old, new)
    return rendered


def _merge_mapping_section(config: dict, key: str, additions: object) -> None:
    if not isinstance(additions, dict) or not additions:
        return
    section = config.setdefault(key, {})
    if isinstance(section, dict):
        for sub_key, sub_val in additions.items():
            section[sub_key] = sub_val


def _render_design_template(
    filename: str,
    raw_text: str,
    *,
    name: str,
    entry: dict,
    scaffold: bool,
) -> str:
    text = raw_text.replace("<project>", name)
    data = json.loads(text)
    if filename == "policy.json":
        src_roots = entry.get("source_roots") or []
        if src_roots and src_roots[0] != ".":
            data["root"] = str(src_roots[0])
    elif filename == "runtime.json" and scaffold and not data.get("nodes"):
        subsystems = entry.get("subsystems") or []
        label = (
            str(subsystems[0].get("label") or "core")
            if subsystems and isinstance(subsystems[0], dict)
            else "core"
        )
        pkgs = (
            list(subsystems[0].get("packages") or [label])
            if subsystems and isinstance(subsystems[0], dict)
            else [label]
        )
        data["nodes"] = [
            {
                "id": label,
                "package": pkgs[0],
                "x": 80,
                "y": 80,
                "w": 220,
                "h": 80,
                "label": label,
                "sub": "initial module boundary",
                "note": None,
                "tone": "core",
            }
        ]
    return json.dumps(data, indent=2) + "\n"


def _scaffold_file(path: Path, content: str, *, dry_run: bool, actions: list[str]) -> None:
    if path.exists():
        return
    actions.append(f"scaffold: {path}")
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _scaffold_dir(path: Path, *, dry_run: bool, actions: list[str]) -> None:
    if path.exists():
        return
    actions.append(f"scaffold: {path}/")
    if not dry_run:
        path.mkdir(parents=True, exist_ok=True)


def _spec_document(subsystem_label: str, *, name: str, pkg_rel: str, first_pkg: str) -> str:
    return (
        f"# {subsystem_label}\n\n"
        "## Responsibility\n"
        f"Owns the `{subsystem_label}` module boundaries for `{name}`.\n\n"
        "## Structure\n"
        f"Minimal package layout under `{pkg_rel}/{first_pkg}/`.\n\n"
        "## Classes\n"
        "| Class | What it does |\n"
        "|---|---|\n\n"
        "## Flow\n"
        "Domain logic executes inside pure core modules behind explicit adapter seams.\n\n"
        "## Design rules\n"
        "- Keep pure core independent of concrete I/O adapters.\n\n"
        "## Rejected\n"
        "- None recorded yet.\n"
    )


def _apply_scaffold(project: Path, *, name: str, entry: dict, dry_run: bool) -> list[str]:
    actions: list[str] = []
    _scaffold_dir(project, dry_run=dry_run, actions=actions)
    src_roots = list(entry.get("source_roots") or ["src"])
    pkg_rel = "src" if src_roots[0] == "." else src_roots[0]
    src_dir = project if src_roots[0] == "." else project / pkg_rel
    _scaffold_dir(src_dir, dry_run=dry_run, actions=actions)

    subsystems = entry.get("subsystems") or [{"number": "01", "label": "core", "packages": ["core"]}]
    first_pkg = "core"
    if isinstance(subsystems[0], dict) and subsystems[0].get("packages"):
        first_pkg = str(subsystems[0]["packages"][0])
    pkg_dir = src_dir / first_pkg
    _scaffold_file(
        pkg_dir / "__init__.py",
        f'"""Starter `{first_pkg}` package for {name}."""\n',
        dry_run=dry_run,
        actions=actions,
    )

    unit_rel = str(entry.get("unit_paths") or "tests/unit")
    unit_dir = project / unit_rel
    _scaffold_dir(unit_dir, dry_run=dry_run, actions=actions)
    has_existing_unit = unit_dir.is_dir() and any(unit_dir.glob("test_*.py"))
    if not has_existing_unit:
        _scaffold_file(
            unit_dir / "test_smoke.py",
            f"import {first_pkg}\n\n\ndef test_package_imports():\n    assert {first_pkg}.__name__ == {first_pkg!r}\n",
            dry_run=dry_run,
            actions=actions,
        )

    features_rel = str(entry.get("features") or "tests/features")
    _scaffold_dir(project / features_rel, dry_run=dry_run, actions=actions)

    docs_rel = str(entry.get("docs_root") or "docs")
    specs = entry.get("specs") or {"01-core.md": first_pkg}
    for spec_name, subsystem_label in specs.items():
        spec_text = _spec_document(
            subsystem_label, name=name, pkg_rel=pkg_rel, first_pkg=first_pkg
        )
        _scaffold_file(
            project / docs_rel / "specs" / spec_name,
            spec_text,
            dry_run=dry_run,
            actions=actions,
        )

    pyproject_text = (
        "[project]\n"
        f'name = "{name}"\n'
        'version = "0.1.0"\n'
        'requires-python = ">=3.11"\n\n'
        "[tool.pytest.ini_options]\n"
        f'pythonpath = [{pkg_rel!r}]\n\n'
        "[tool.ruff]\n"
        "line-length = 88\n"
    )
    _scaffold_file(project / "pyproject.toml", pyproject_text, dry_run=dry_run, actions=actions)
    _scaffold_file(
        project / ".gitignore",
        "__pycache__/\n*.py[cod]\n.venv/\n.pytest_cache/\n.ruff_cache/\n.coverage\ndist/\nbuild/\n",
        dry_run=dry_run,
        actions=actions,
    )
    return actions


_SIDECAR_RUNNER = '''#!/usr/bin/env python3
"""Worktree-aware acceptance runner for a sidecar project vault.

Runs the project's own acceptance script from ``SWARM_WORKDIR`` (falling back
to the current directory) and keeps generated artifacts under
``SWARM_ARTIFACTS_DIR`` when one is provided.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def main() -> int:
    workdir = Path(os.environ.get("SWARM_WORKDIR") or os.getcwd()).expanduser().resolve()
    artifacts = os.environ.get("SWARM_ARTIFACTS_DIR", "").strip()
    if artifacts:
        Path(artifacts).expanduser().resolve().mkdir(parents=True, exist_ok=True)
    runner = workdir / "tests" / "acceptance" / "run_acceptance.py"
    if not runner.is_file():
        print(f"acceptance: no runner at {runner}", file=sys.stderr)
        return 1
    env = dict(os.environ)
    env["SWARM_WORKDIR"] = str(workdir)
    if artifacts:
        env["SWARM_ARTIFACTS_DIR"] = str(Path(artifacts).expanduser().resolve())
    return subprocess.call([sys.executable, str(runner)], cwd=str(workdir), env=env)


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _resolve_sidecar_path(pack: Path, name: str, candidate: object) -> tuple[str, Path]:
    """Return ``(portable_config_value, resolved_directory)`` for a sidecar."""
    text = str(candidate).strip()
    if text.lower() == "auto":
        raw = f"<PACK>/local/vault/{name}"
        return raw, (pack / "local" / "vault" / name).resolve()
    expanded = os.path.expanduser(text.replace("<PACK>", str(pack)))
    path = Path(expanded)
    if not path.is_absolute():
        path = pack / path
    resolved = path.resolve()
    pack_resolved = pack.resolve()
    try:
        rel = resolved.relative_to(pack_resolved)
    except ValueError:
        raw = str(resolved)
    else:
        raw = f"<PACK>/{rel.as_posix()}" if rel.parts else "<PACK>"
    return raw, resolved


def _prepare_sidecar(
    sidecar_dir: Path,
    *,
    name: str,
    entry: dict,
    scaffold: bool,
    dry_run: bool,
) -> list[str]:
    """Create the sidecar vault skeleton; never touches the project checkout."""
    actions: list[str] = []
    specs_dir = sidecar_dir / "docs" / "specs"
    features_dir = sidecar_dir / "features"
    acceptance_dir = sidecar_dir / "acceptance"
    for directory in (specs_dir, features_dir, acceptance_dir):
        if directory.exists():
            continue
        actions.append(f"mkdir: {directory}")
        if not dry_run:
            directory.mkdir(parents=True, exist_ok=True)
    runner = acceptance_dir / "run_acceptance.py"
    if runner.exists():
        actions.append(f"kept: {runner}")
    else:
        actions.append(f"write: {runner}")
        if not dry_run:
            acceptance_dir.mkdir(parents=True, exist_ok=True)
            runner.write_text(_SIDECAR_RUNNER, encoding="utf-8")
            runner.chmod(0o755)
    if scaffold:
        src_roots = list(entry.get("source_roots") or ["src"])
        pkg_rel = "src" if src_roots[0] == "." else str(src_roots[0])
        subsystems = entry.get("subsystems") or [
            {"number": "01", "label": "core", "packages": ["core"]}
        ]
        first_pkg = "core"
        if isinstance(subsystems[0], dict) and subsystems[0].get("packages"):
            first_pkg = str(subsystems[0]["packages"][0])
        specs = entry.get("specs") or {"01-core.md": first_pkg}
        for spec_name, subsystem_label in specs.items():
            destination = specs_dir / spec_name
            if destination.exists():
                actions.append(f"kept: {destination}")
                continue
            actions.append(f"write: {destination}")
            if not dry_run:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text(
                    _spec_document(
                        subsystem_label,
                        name=name,
                        pkg_rel=pkg_rel,
                        first_pkg=first_pkg,
                    ),
                    encoding="utf-8",
                )
    return actions


def apply_answers(
    pack: Path,
    answers: dict,
    dry_run: bool = False,
    scaffold: bool = False,
) -> list[str]:
    """Create local config, optional scaffold/toolchains/remotes, design folder, and `PROJECT.md`."""
    actions: list[str] = []
    name = answers.get("name")
    root = answers.get("root")
    if not name or not root:
        raise ValueError("answers need `name` and `root`")
    use_scaffold = bool(scaffold or answers.get("scaffold", False))
    project = Path(root).expanduser().resolve()
    sidecar_flag = answers.get("sidecar")
    sidecar_ans = answers.get("sidecar_root")
    sidecar_active = bool(sidecar_flag or sidecar_ans)
    sidecar_raw = ""
    sidecar_dir: Path | None = None
    if sidecar_active:
        if sidecar_flag is True or sidecar_ans == "auto":
            sidecar_raw, sidecar_dir = _resolve_sidecar_path(pack, str(name), "auto")
        elif isinstance(sidecar_flag, str) and sidecar_flag.strip().lower() == "auto":
            sidecar_raw, sidecar_dir = _resolve_sidecar_path(pack, str(name), "auto")
        else:
            candidate = (
                sidecar_flag
                if sidecar_flag not in (None, "", False)
                else sidecar_ans
            )
            sidecar_raw, sidecar_dir = _resolve_sidecar_path(
                pack, str(name), candidate
            )

    config_file = pack / "config" / "pack.local.json"
    if config_file.is_file():
        config = json.loads(config_file.read_text(encoding="utf-8"))
    else:
        config = {
            "selector_env": "PACK_PROJECT",
            "default_project": name,
            "projects": {},
        }

    reserved = {
        "name",
        "root",
        "toolchains",
        "remotes",
        "scaffold",
        "sidecar",
        "sidecar_root",
    }
    entry = {key: value for key, value in answers.items() if key not in reserved}
    entry.setdefault("worktree_mode", True)
    if use_scaffold and not entry.get("source_roots"):
        entry["source_roots"] = ["src"]
        entry.setdefault("class_root", "src")
    entry["project_root"] = os.path.relpath(project, pack)
    if use_scaffold:
        entry.setdefault("test_paths", ["tests"])
        entry.setdefault("unit_paths", "tests/unit")
        entry.setdefault("features", "tests/features")
        entry.setdefault("docs_root", "docs")
        entry.setdefault("design_root", "design")
        entry.setdefault("specs", {"01-core.md": "core"})
        entry.setdefault(
            "subsystems", [{"number": "01", "label": "core", "packages": ["core"]}]
        )
        if not sidecar_active:
            actions.extend(
                _apply_scaffold(project, name=name, entry=entry, dry_run=dry_run)
            )
    if sidecar_active and sidecar_dir is not None:
        entry["sidecar_root"] = sidecar_raw
        entry["docs_root"] = f"{sidecar_raw}/docs"
        entry["design_root"] = f"{sidecar_raw}/design"
        entry["policy_file"] = f"{sidecar_raw}/design/policy.json"
        entry["features"] = f"{sidecar_raw}/features"
        entry["baseline_file"] = f"{sidecar_raw}/baseline.json"
        gates = entry.get("gates")
        has_acceptance = isinstance(gates, dict) and bool(gates.get("acceptance"))
        if not has_acceptance and not entry.get("acceptance_command"):
            if not isinstance(gates, dict):
                gates = {}
                entry["gates"] = gates
            gates["acceptance"] = [
                "python3",
                f"{sidecar_raw}/acceptance/run_acceptance.py",
            ]
            entry["acceptance_command"] = (
                f"python3 {sidecar_raw}/acceptance/run_acceptance.py"
            )
        actions.extend(
            _prepare_sidecar(
                sidecar_dir,
                name=str(name),
                entry=entry,
                scaffold=use_scaffold,
                dry_run=dry_run,
            )
        )

    config["projects"][name] = entry
    if not config.get("default_project"):
        config["default_project"] = name
    config.setdefault(
        "concurrency",
        {
            "max_agents": "auto",
            "max_worktrees": 32,
            "agent_ram_mb": 350,
            "hard_max_agents": 64,
        },
    )
    config.setdefault(
        "admission",
        {
            "weighted": True,
            "memory_floor_mb": 1500,
        },
    )
    _merge_mapping_section(config, "toolchains", answers.get("toolchains"))
    _merge_mapping_section(config, "remotes", answers.get("remotes"))
    actions.append(f"config: {config_file} (project {name})")

    design_root = entry.get("design_root")
    if design_root:
        target = (
            sidecar_dir / "design"
            if sidecar_active and sidecar_dir is not None
            else project / design_root
        )
        for filename in DESIGN_FILES:
            destination = target / filename
            if destination.exists():
                actions.append(f"kept: {destination}")
                continue
            source = pack / "examples" / "design" / filename
            actions.append(f"copy: {source} -> {destination}")
            if not dry_run:
                destination.parent.mkdir(parents=True, exist_ok=True)
                raw = source.read_text(encoding="utf-8")
                rendered_design = _render_design_template(
                    filename, raw, name=name, entry=entry, scaffold=use_scaffold
                )
                destination.write_text(rendered_design, encoding="utf-8")

    project_md = pack / "PROJECT.md"
    if not project_md.exists():
        example_path = pack / "PROJECT.md.example"
        template = example_path.read_text(encoding="utf-8")
        rendered = _render_project_md(template, name=name, entry=entry, root=project)
        actions.append(f"write: {project_md} (from PROJECT.md.example)")
        if not dry_run:
            project_md.write_text(rendered, encoding="utf-8")

    scratch = pack / "tmp" / name
    actions.append(f"mkdir: {scratch}")
    if not dry_run:
        scratch.mkdir(parents=True, exist_ok=True)

    if not dry_run:
        config_file.parent.mkdir(parents=True, exist_ok=True)
        config_file.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        ignore = pack / ".gitignore"
        if ignore.is_file():
            existing = ignore.read_text(encoding="utf-8")
            lines = existing.splitlines()
            missing = [item for item in _GITIGNORE_DEFAULTS if item not in lines]
            if missing:
                ignore.write_text(
                    existing.rstrip("\n") + "\n" + "\n".join(missing) + "\n",
                    encoding="utf-8",
                )
    return actions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    inspect = commands.add_parser(
        "inspect", help="detect layout, tooling, and write brief"
    )
    inspect.add_argument("--root", required=True)
    inspect.add_argument("--name", default="")
    inspect.add_argument("--json", action="store_true")
    inspect.add_argument(
        "--sidecar",
        nargs="?",
        const="auto",
        default="",
        help="record a sidecar vault recommendation (default: <PACK>/local/vault/<name>)",
    )
    apply = commands.add_parser("apply", help="install from an answers file")
    apply.add_argument("--answers", default="")
    apply.add_argument("--root", default="", help="project root (alternative to --answers)")
    apply.add_argument("--name", default="", help="project name (alternative to --answers)")
    apply.add_argument(
        "--scaffold",
        action="store_true",
        help="create missing starter src/, tests/, docs/specs/, and pyproject.toml for a greenfield project",
    )
    apply.add_argument("--dry-run", action="store_true")
    apply.add_argument(
        "--sidecar",
        nargs="?",
        const="auto",
        default="",
        help="keep docs/design/features in a sidecar vault instead of the project repo",
    )
    args = parser.parse_args(argv)

    if args.command == "inspect":
        report = detect(Path(args.root))
        if args.name:
            report["name"] = args.name
            report.update(detect_artifact_mode(Path(report["root"]), PACK, args.name))
        report["recommended_sidecar"] = f"<PACK>/local/vault/{report['name']}"
        if args.sidecar:
            if args.sidecar != "auto":
                report["recommended_sidecar"] = args.sidecar
            target_skeleton = report.get("recommended_scaffold")
            if isinstance(target_skeleton, dict):
                target_skeleton["sidecar_root"] = report["recommended_sidecar"]
            else:
                report["entry"]["sidecar_root"] = report["recommended_sidecar"]
        text = brief(report)
        scratch = PACK / "tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        (scratch / "install-brief.md").write_text(text, encoding="utf-8")
        print(json.dumps(report, indent=2) if args.json else text)
        return 0

    try:
        if args.answers:
            answers = json.loads(Path(args.answers).read_text(encoding="utf-8"))
            if not isinstance(answers, dict):
                raise ValueError("answers file must contain a JSON object")
        else:
            if not args.root:
                raise ValueError(
                    "answers need `name` and `root` (pass --answers or --root)"
                )
            answers = {}
        if args.root:
            answers["root"] = args.root
        if args.name:
            answers["name"] = args.name
        if args.sidecar:
            answers["sidecar"] = args.sidecar
        for action in apply_answers(
            PACK, answers, dry_run=args.dry_run, scaffold=args.scaffold
        ):
            print(action)
    except (OSError, ValueError, KeyError) as error:
        print(f"install: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
