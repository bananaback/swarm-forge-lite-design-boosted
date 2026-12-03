#!/usr/bin/env python3
"""Install this pack for one project: inspect, ask, apply.

    python3 tools/install.py inspect --root ../myproj
    python3 tools/install.py apply --answers tmp/install-answers.json [--dry-run]

`inspect` writes a brief: layout facts, guesses, missing answers, and detected
Python/native tooling. `apply` turns an answers file into
`config/pack.local.json`, a `design/` folder, and an untracked `PROJECT.md`.
Neither command ever prompts: an agent asks once, installs approved tools, and
applies the answers.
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


def _git_root(path: Path) -> Path:
    result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    return Path(result.stdout.strip()) if result.returncode == 0 else path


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
            if d not in _SKIP_SCAN_DIRS and not d.startswith(".")
        ]
        _ = dirpath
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


def detect(root: Path) -> dict:
    """Facts, guesses, tooling, and gaps for one project tree; never writes."""
    root = root.resolve()
    top = _git_root(root)
    source = _first_dir(top, SOURCE_CANDIDATES)
    docs = top / "docs"
    tests = top / "tests"
    acceptance = tests / "acceptance" / "run_acceptance.py"
    subsystems = []
    if source and (top / source).is_dir():
        for package in sorted(p for p in (top / source).iterdir() if p.is_dir()):
            if not package.name.startswith(("__", ".")):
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
        "umlview": {
            "policy": "design/policy.json",
            "out": f"<PACK>/tmp/{top.name}/uml",
        },
    }
    certainties = {
        key: ("fact" if value else "missing") for key, value in entry.items()
    }
    for key in ("design_root", "artifacts_root", "umlview"):
        certainties[key] = "guess"
    questions = [key for key, value in certainties.items() if value == "missing"]
    tooling = detect_tooling(top)
    return {
        "name": top.name.lower(),
        "root": str(top),
        "entry": entry,
        "certainties": certainties,
        "questions": questions,
        "tooling": tooling,
    }


def brief(report: dict) -> str:
    tooling = report.get("tooling") or {}
    lines = [
        f"# Install brief — {report['name']}",
        "",
        f"Detected root: `{report['root']}`",
        "",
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
        "## Questions",
        "",
    ]
    lines += [f"- {question}" for question in report["questions"]] or ["- none"]
    lines += [
        "",
        "## Answers skeleton",
        "",
        "```json",
        json.dumps(
            {"name": report["name"], "root": report["root"], **report["entry"]},
            indent=2,
        ),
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


def apply_answers(pack: Path, answers: dict, dry_run: bool = False) -> list[str]:
    """Create local config, optional toolchains/remotes, design folder, and `PROJECT.md`."""
    actions: list[str] = []
    name = answers.get("name")
    root = answers.get("root")
    if not name or not root:
        raise ValueError("answers need `name` and `root`")
    project = Path(root).expanduser().resolve()

    config_file = pack / "config" / "pack.local.json"
    if config_file.is_file():
        config = json.loads(config_file.read_text(encoding="utf-8"))
    else:
        config = {
            "selector_env": "PACK_PROJECT",
            "default_project": name,
            "projects": {},
        }

    reserved = {"name", "root", "toolchains", "remotes"}
    entry = {key: value for key, value in answers.items() if key not in reserved}
    entry["project_root"] = os.path.relpath(project, pack)
    config["projects"][name] = entry
    if not config.get("default_project"):
        config["default_project"] = name
    _merge_mapping_section(config, "toolchains", answers.get("toolchains"))
    _merge_mapping_section(config, "remotes", answers.get("remotes"))
    actions.append(f"config: {config_file} (project {name})")

    design_root = entry.get("design_root")
    if design_root:
        target = project / design_root
        for filename in DESIGN_FILES:
            destination = target / filename
            if destination.exists():
                actions.append(f"kept: {destination}")
                continue
            source = pack / "examples" / "design" / filename
            actions.append(f"copy: {source} -> {destination}")
            if not dry_run:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)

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
    apply = commands.add_parser("apply", help="install from an answers file")
    apply.add_argument("--answers", required=True)
    apply.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "inspect":
        report = detect(Path(args.root))
        if args.name:
            report["name"] = args.name
        text = brief(report)
        scratch = PACK / "tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        (scratch / "install-brief.md").write_text(text, encoding="utf-8")
        print(json.dumps(report, indent=2) if args.json else text)
        return 0

    try:
        answers = json.loads(Path(args.answers).read_text(encoding="utf-8"))
        for action in apply_answers(PACK, answers, dry_run=args.dry_run):
            print(action)
    except (OSError, ValueError, KeyError) as error:
        print(f"install: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
