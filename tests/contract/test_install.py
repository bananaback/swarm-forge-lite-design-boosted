"""`install.py` detects a tree, then writes only what the answers allow."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]


def _install():
    spec = importlib.util.spec_from_file_location(
        "install", PACK / "tools" / "install.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _tree(tmp_path: Path) -> Path:
    root = tmp_path / "toy"
    _write(root / "app" / "demo" / "core.py", "class Thing:\n    pass\n")
    _write(root / "tests" / "unit" / "test_core.py", "def test_x():\n    pass\n")
    _write(root / "tests" / "features" / "demo.feature", "Feature: demo\n")
    _write(root / "docs" / "specs" / "01-demo.md", "# demo\n")
    return root


def _pack(tmp_path: Path) -> Path:
    pack = tmp_path / "pack"
    for name in ("runtime.json", "overlay.json", "policy.json"):
        _write(pack / "examples" / "design" / name, "{}")
    _write(pack / "PROJECT.md.example", "# Project\n\n## Environment\n\nx\n")
    _write(pack / ".gitignore", "tmp/\n")
    return pack


def test_inspect_detects_the_usual_layout(tmp_path):
    install = _install()
    root = _tree(tmp_path)

    report = install.detect(root)

    assert report["entry"]["source_roots"] == ["app"]
    assert report["entry"]["unit_paths"] == "tests/unit"
    assert report["entry"]["features"] == "tests/features"
    assert report["entry"]["specs"] == {"01-demo.md": "demo"}
    assert report["entry"]["acceptance_command"] == ""


def test_inspect_asks_only_for_what_it_cannot_find(tmp_path):
    install = _install()
    root = _tree(tmp_path)

    report = install.detect(root)

    assert report["questions"] == ["acceptance_command"]


def test_apply_writes_config_design_and_project_record(tmp_path):
    install = _install()
    pack = _pack(tmp_path)
    _write(
        pack / "config" / "pack.schema.json",
        (PACK / "config" / "pack.schema.json").read_text(encoding="utf-8"),
    )
    root = _tree(tmp_path)
    answers = {
        "name": "demo",
        "root": str(root),
        "source_roots": ["app"],
        "class_root": "app",
        "docs_root": "docs",
        "design_root": "design",
        "unit_paths": "tests/unit",
        "artifacts_root": "<PACK>/tmp/demo",
    }

    install.apply_answers(pack, answers)

    config = json.loads((pack / "config" / "pack.local.json").read_text())
    assert config["projects"]["demo"]["project_root"]
    assert (root / "design" / "runtime.json").is_file()
    assert (root / "design" / "overlay.json").is_file()
    assert (root / "design" / "policy.json").is_file()
    assert (pack / "PROJECT.md").is_file()
    assert (pack / "tmp" / "demo").is_dir()
    assert "config/pack.local.json" in (pack / ".gitignore").read_text()


def test_apply_init_docs_flag_bootstraps_tracked_docs_without_config_leak(tmp_path):
    install = _install()
    pack = _pack(tmp_path)
    _write(
        pack / "config" / "pack.schema.json",
        (PACK / "config" / "pack.schema.json").read_text(encoding="utf-8"),
    )
    root = _tree(tmp_path)
    answers = {"name": "demo", "root": str(root), "source_roots": ["app"]}
    answers_file = tmp_path / "answers.json"
    answers_file.write_text(json.dumps(answers), encoding="utf-8")

    original_pack = install.PACK
    install.PACK = pack
    try:
        assert install.main(["apply", "--answers", str(answers_file), "--init-docs"]) == 0
    finally:
        install.PACK = original_pack

    expected = (
        "AGENTS.md",
        "PROJECT.md",
        "CHARTER.md",
        "MILESTONES.md",
        "WISHLIST.md",
        "TASKBOARD.md",
    )
    for doc in expected:
        assert (root / doc).is_file(), f"missing {doc}"
    config = json.loads((pack / "config" / "pack.local.json").read_text())
    assert "init_docs" not in config
    assert "init_docs" not in config["projects"]["demo"]


def test_apply_honors_init_docs_true_in_answers_json(tmp_path):
    install = _install()
    pack = _pack(tmp_path)
    _write(
        pack / "config" / "pack.schema.json",
        (PACK / "config" / "pack.schema.json").read_text(encoding="utf-8"),
    )
    root = _tree(tmp_path)
    answers = {
        "name": "demo",
        "root": str(root),
        "source_roots": ["app"],
        "init_docs": True,
    }

    install.apply_answers(pack, answers)

    docs = sorted(
        path.name
        for path in root.glob("*.md")
        if path.name
        in {
            "AGENTS.md",
            "PROJECT.md",
            "CHARTER.md",
            "MILESTONES.md",
            "WISHLIST.md",
            "TASKBOARD.md",
        }
    )
    assert docs == [
        "AGENTS.md",
        "CHARTER.md",
        "MILESTONES.md",
        "PROJECT.md",
        "TASKBOARD.md",
        "WISHLIST.md",
    ]
    config = json.loads((pack / "config" / "pack.local.json").read_text())
    assert "init_docs" not in config["projects"]["demo"]
    assert "init_docs" not in config


def test_apply_is_idempotent(tmp_path):
    install = _install()
    pack = _pack(tmp_path)
    _write(
        pack / "config" / "pack.schema.json",
        (PACK / "config" / "pack.schema.json").read_text(encoding="utf-8"),
    )
    root = _tree(tmp_path)
    answers = {
        "name": "demo",
        "root": str(root),
        "source_roots": ["app"],
        "design_root": "design",
    }

    install.apply_answers(pack, answers)
    before = (root / "design" / "runtime.json").read_text()
    actions = install.apply_answers(pack, answers)

    assert any("kept" in action for action in actions)
    assert any("config:" in action for action in actions)
    assert (root / "design" / "runtime.json").read_text() == before


def test_dry_run_writes_nothing(tmp_path):
    install = _install()
    pack = _pack(tmp_path)
    _write(
        pack / "config" / "pack.schema.json",
        (PACK / "config" / "pack.schema.json").read_text(encoding="utf-8"),
    )
    root = _tree(tmp_path)
    answers = {
        "name": "demo",
        "root": str(root),
        "source_roots": ["app"],
        "design_root": "design",
    }

    install.apply_answers(pack, answers, dry_run=True)

    assert not (pack / "config" / "pack.local.json").exists()
    assert not (root / "design").exists()


def test_answers_without_a_name_are_refused(tmp_path):
    install = _install()
    pack = _pack(tmp_path)
    _write(
        pack / "config" / "pack.schema.json",
        (PACK / "config" / "pack.schema.json").read_text(encoding="utf-8"),
    )

    try:
        install.apply_answers(pack, {"root": str(tmp_path / "x")})
    except ValueError as error:
        assert "name" in str(error)
    else:
        raise AssertionError("apply accepted answers without a name")


def test_a_missing_project_record_is_copied_from_the_example(tmp_path):
    install = _install()
    pack = _pack(tmp_path)
    _write(
        pack / "config" / "pack.schema.json",
        (PACK / "config" / "pack.schema.json").read_text(encoding="utf-8"),
    )
    root = _tree(tmp_path)
    (pack / "PROJECT.md.example").unlink()

    try:
        install.apply_answers(pack, {"name": "demo", "root": str(root)})
    except OSError:
        pass

    assert not (pack / "PROJECT.md").exists()


def test_detect_tooling_venv_and_native_sources(tmp_path):
    install = _install()
    root = _tree(tmp_path)
    _write(root / "src" / "plugin.cpp", "int f() { return 0; }\n")
    venv_py = root / ".venv" / "bin" / "python3"
    _write(venv_py, '#!/bin/sh\necho \'{"pytest": true, "coverage": false}\'\n')
    venv_py.chmod(0o755)

    report = install.detect(root)
    tooling = report["tooling"]
    assert tooling["has_native"] is True
    assert "gcc" in tooling["native_tools"]
    assert tooling["selected_python"] == str(venv_py)
    rendered = install.brief(report)
    assert "## Tooling & Environment" in rendered
    assert "native_tools" in rendered


def test_apply_merges_toolchains_remotes_and_renders_project_md(tmp_path):
    install = _install()
    pack = _pack(tmp_path)
    _write(
        pack / "config" / "pack.schema.json",
        (PACK / "config" / "pack.schema.json").read_text(encoding="utf-8"),
    )
    _write(
        pack / "PROJECT.md.example",
        "# Project\n| <name> | <project_root> | <source_roots> | <docs_root> | <design_root> | <artifacts_root> |\n",
    )
    root = _tree(tmp_path)
    answers = {
        "name": "demo",
        "root": str(root),
        "source_roots": ["app"],
        "docs_root": "docs",
        "design_root": "design",
        "artifacts_root": "<PACK>/tmp/demo",
        "toolchains": {"local": {"python": "/usr/bin/python3"}},
        "remotes": {"gpu": {"host": "10.0.0.2", "protected": True}},
    }

    install.apply_answers(pack, answers)

    cfg = json.loads((pack / "config" / "pack.local.json").read_text(encoding="utf-8"))
    assert cfg["toolchains"]["local"]["python"] == "/usr/bin/python3"
    assert cfg["remotes"]["gpu"]["host"] == "10.0.0.2"
    assert "toolchains" not in cfg["projects"]["demo"]
    assert "remotes" not in cfg["projects"]["demo"]

    project_md = (pack / "PROJECT.md").read_text(encoding="utf-8")
    assert "| demo |" in project_md
    assert "<name>" not in project_md
    assert "<project_root>" not in project_md

    (pack / "PROJECT.md").write_text("# Custom keep\n", encoding="utf-8")
    install.apply_answers(pack, answers)
    assert (pack / "PROJECT.md").read_text(encoding="utf-8") == "# Custom keep\n"


def test_greenfield_detection_and_pack_self_exclusion(tmp_path, monkeypatch):
    install = _install()
    workspace = tmp_path / "fresh-app"
    pack = workspace / "swarm-forge-lite"
    # Pollute pack with its own tools/tests/native files to ensure self-exclusion works
    _write(pack / "tools" / "helper.cpp", "int main() { return 0; }\n")
    _write(pack / "src" / "internal.py", "x = 1\n")
    monkeypatch.setattr(install, "PACK", pack)

    report = install.detect(workspace)
    assert report["workspace_mode"] == "greenfield"
    assert report["exists"] is True
    assert report["sibling_projects"] == []
    assert report["entry"]["source_roots"] == []
    assert report["tooling"]["has_native"] is False
    assert report["recommended_scaffold"]["scaffold"] is True
    assert "## Recommended greenfield scaffold answers" in install.brief(report)


def test_multi_project_detection_lists_siblings_and_skips_pack(tmp_path, monkeypatch):
    install = _install()
    ws = tmp_path / "workspace"
    pack = ws / "swarm-forge-lite"
    _write(pack / "tools" / "sf.py", "# pack\n")
    _write(ws / "service-a" / "pyproject.toml", "[project]\nname = 'service-a'\n")
    _write(ws / "service-b" / "src" / "pkg.py", "x = 1\n")
    _write(ws / "notes" / "readme.txt", "ignore non-project folder\n")
    monkeypatch.setattr(install, "PACK", pack)

    report = install.detect(ws)
    assert report["workspace_mode"] == "multi_project"
    assert report["sibling_projects"] == ["service-a", "service-b"]
    rendered = install.brief(report)
    assert "## Sibling projects" in rendered
    assert "service-a" in rendered


def test_greenfield_scaffold_dry_run_and_doctor_passes(tmp_path):
    install = _install()
    import sys

    sys.path.insert(0, str(PACK / "tools"))
    sys.path.insert(0, str(PACK / "tools" / "shared"))
    import doctor
    import packconfig

    pack = _pack(tmp_path)
    _write(
        pack / "config" / "pack.schema.json",
        (PACK / "config" / "pack.schema.json").read_text(encoding="utf-8"),
    )
    _write(
        pack / "examples" / "design" / "runtime.json",
        json.dumps({"title": "<project> — runtime architecture", "canvas": [1200, 700], "zones": [], "nodes": [], "edges": []}),
    )
    _write(
        pack / "examples" / "design" / "policy.json",
        json.dumps({"title": "<project>", "root": "app", "prefix": "", "order": [], "levels": [], "foreign": [], "edge_kinds": {}, "omit": [], "proposals": []}),
    )
    project = tmp_path / "brand-new"
    project.mkdir()

    report = install.detect(project)
    answers = report["recommended_scaffold"]

    dry_actions = install.apply_answers(pack, answers, dry_run=True, scaffold=True)
    assert any(a.startswith("scaffold:") for a in dry_actions)
    assert not (project / "src").exists()
    assert not (pack / "config" / "pack.local.json").exists()

    install.apply_answers(pack, answers, scaffold=True)
    assert (project / "src" / "core" / "__init__.py").is_file()
    assert (project / "tests" / "unit" / "test_smoke.py").is_file()
    assert (project / "docs" / "specs" / "01-core.md").is_file()
    assert (project / "pyproject.toml").is_file()

    runtime_data = json.loads((project / "design" / "runtime.json").read_text(encoding="utf-8"))
    assert runtime_data["title"] == "brand-new — runtime architecture"
    assert runtime_data["nodes"][0]["package"] == "core"
    policy_data = json.loads((project / "design" / "policy.json").read_text(encoding="utf-8"))
    assert policy_data["title"] == "brand-new"
    assert policy_data["root"] == "src"

    cfg = packconfig.load(pack)
    assert "scaffold" not in cfg["projects"]["brand-new"]
    rows = doctor.run(pack, cfg, "brand-new")
    failures = [text for status, text in rows if status == "fail"]
    assert failures == [], failures

    # Idempotency: existing scaffolded files are never overwritten
    custom_spec = "# custom kept\n"
    (project / "docs" / "specs" / "01-core.md").write_text(custom_spec, encoding="utf-8")
    install.apply_answers(pack, answers, scaffold=True)
    assert (project / "docs" / "specs" / "01-core.md").read_text(encoding="utf-8") == custom_spec
